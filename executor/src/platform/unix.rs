//! Unix sandbox: rlimits applied in the child, process-group kill, wait4 rusage.

use std::io;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd, RawFd};
use std::os::unix::process::CommandExt;
use std::process::{Child, Command};
use std::time::{Duration, Instant};

use std::sync::OnceLock;
use std::sync::atomic::{AtomicI32, Ordering};

use super::{ResolvedLimits, Wait};

/// PGID of the child currently running, or 0. Read by the signal handler.
///
/// PR_SET_PDEATHSIG (below) kills the direct child when this executor dies, but
/// NOT its descendants: verified — killing the executor reaped `python3` and
/// left its `sleep` grandchild reparented to init with no wall clock on it.
/// The grandchild IS in the child's process group, so killing that group covers
/// the whole tree — but only this process knows the pgid, so it has to do it.
static CHILD_PGID: AtomicI32 = AtomicI32::new(0);

/// Async-signal-safe. `kill` and `_exit` are on the POSIX async-signal-safe
/// list; `killpg` is NOT, which is why the negative-pid form of `kill` is used
/// here even though `killpg(pgid, ...)` reads better.
extern "C" fn terminate_child_group(sig: libc::c_int) {
    let pgid = CHILD_PGID.load(Ordering::SeqCst);
    kill_run(pgid);
    unsafe { libc::_exit(128 + sig) };
}

/// Kill the run's process group and its first process, which share one id.
/// Best-effort, so the return values are not checked. Async-signal-safe.
///
/// Only for a child that has not been reaped: until then the id is its own.
fn kill_run(pgid: libc::pid_t) {
    // > 1, not > 0. kill(-1, SIGKILL) is not "kill process group 1" — POSIX
    // defines it as every process the caller may signal, which in a container
    // or a fresh PID namespace is the whole world including this executor.
    // A pgid of 1 should never happen; the cost of being wrong about that is
    // total, and the guard is one character.
    if pgid > 1 {
        unsafe {
            libc::kill(-pgid, libc::SIGKILL);
            libc::kill(pgid, libc::SIGKILL);
        }
    }
}

/// How long a killed child may take to be reaped. It is normally immediate;
/// this keeps the executor from waiting on one that is stuck in the kernel.
const REAP_LIMIT: Duration = Duration::from_secs(2);

/// The wait status that `waitid` reported for a child that has ended.
fn ended_status(info: &libc::siginfo_t) -> libc::c_int {
    let status = unsafe { info.si_status() };
    if info.si_code == libc::CLD_EXITED {
        (status & 0xff) << 8
    } else {
        status // the signal
    }
}

/// Reap `pid`, waiting at most `limit`. False if it could not be reaped.
fn reap_within(
    pid: libc::pid_t,
    limit: Duration,
    status: &mut libc::c_int,
    rusage: &mut libc::rusage,
) -> bool {
    let start = Instant::now();
    loop {
        let r = unsafe { libc::wait4(pid, status, libc::WNOHANG, rusage) };
        if r == pid {
            return true;
        }
        if r == -1 && io::Error::last_os_error().raw_os_error() != Some(libc::EINTR) {
            return false;
        }
        if start.elapsed() >= limit {
            return false;
        }
        std::thread::sleep(Duration::from_millis(1));
    }
}

/// The three signals the handler above covers.
fn term_signal_set() -> libc::sigset_t {
    unsafe {
        let mut set: libc::sigset_t = std::mem::zeroed();
        libc::sigemptyset(&mut set);
        libc::sigaddset(&mut set, libc::SIGTERM);
        libc::sigaddset(&mut set, libc::SIGINT);
        libc::sigaddset(&mut set, libc::SIGHUP);
        set
    }
}

/// Block the termination signals and return the previous mask.
///
/// Without this there is a real window: the handler is installed before
/// `spawn()`, but CHILD_PGID cannot be published until `spawn()` returns a pid.
/// A SIGTERM landing in between finds CHILD_PGID == 0, kills nothing and exits
/// — and PR_SET_PDEATHSIG only reaches the direct child, so a grandchild that
/// had already been forked survives. That is precisely the leak this module
/// exists to close, so the window has to be shut rather than narrowed.
/// Blocking leaves the signal PENDING; it is delivered the moment the mask is
/// restored, by which time the pgid is published.
fn block_term_signals() -> libc::sigset_t {
    unsafe {
        let set = term_signal_set();
        let mut old: libc::sigset_t = std::mem::zeroed();
        libc::pthread_sigmask(libc::SIG_BLOCK, &set, &mut old);
        old
    }
}

fn restore_signal_mask(old: &libc::sigset_t) {
    unsafe { libc::pthread_sigmask(libc::SIG_SETMASK, old, std::ptr::null_mut()) };
}

/// Kill the child's whole group if we are asked to stop. SIGKILL cannot be
/// caught, which is why PR_SET_PDEATHSIG stays as the backstop for that case.
fn install_termination_handler() {
    // Cast through a fn pointer, not the fn item: `fn_item as sighandler_t` is
    // a direct function-item-to-integer cast, which clippy rejects.
    let handler = terminate_child_group as extern "C" fn(libc::c_int);
    let h = handler as usize as libc::sighandler_t;
    unsafe {
        libc::signal(libc::SIGTERM, h);
        libc::signal(libc::SIGINT, h);
        libc::signal(libc::SIGHUP, h);
    }
}

/// rlimits we set, paired with the value we want. Resolved in the PARENT so the
/// setrlimit calls in pre_exec cannot fail: each desired value is clamped to the
/// hard limit we already hold.
///
/// The previous code called setrlimit six times and discarded every return
/// value. A limit that EINVALs — which is exactly what happens when the soft
/// value exceeds the inherited hard ceiling, e.g. a 2 TiB RLIMIT_AS under a
/// restrictive `ulimit -v` — left the sandbox running with NO limit for that
/// resource while reporting success. A safety net that silently fails to attach
/// is worse than none, because it is indistinguishable from one that held.
#[derive(Clone, Copy, Default)]
pub struct Rlimits {
    cpu: u64,
    address_space: Option<u64>,
    fsize: u64,
    nofile: u64,
    nproc: u64,
}

/// The first argument of get/setrlimit is a glibc-specific enum and a plain
/// c_int everywhere else. The gate is target_ENV, not target_os: musl is also
/// `target_os = "linux"` but has no `__rlimit_resource_t`, so keying on the OS
/// compiled fine for gnu and broke both static musl builds — which are the
/// artifacts the README tells people to use on older machines.
#[cfg(all(target_os = "linux", target_env = "gnu"))]
type RlimitResource = libc::__rlimit_resource_t;
#[cfg(not(all(target_os = "linux", target_env = "gnu")))]
type RlimitResource = libc::c_int;

fn hard_limit(resource: RlimitResource) -> Option<u64> {
    let mut rl: libc::rlimit = unsafe { std::mem::zeroed() };
    if unsafe { libc::getrlimit(resource, &mut rl) } == 0 {
        Some(rl.rlim_max)
    } else {
        None
    }
}

/// Clamp `want` to the hard ceiling we actually hold. Returns (value, clamped?).
fn clamp(resource: RlimitResource, want: u64) -> (u64, bool) {
    match hard_limit(resource) {
        // RLIM_INFINITY means no ceiling, so anything we ask for is allowed.
        Some(hard) if hard != libc::RLIM_INFINITY && hard < want => (hard, true),
        _ => (want, false),
    }
}

pub fn resolve(limits: &ResolvedLimits) -> (Rlimits, Vec<&'static str>) {
    let mut unenforced = Vec::new();
    let (cpu, c) = clamp(libc::RLIMIT_CPU, limits.cpu_secs);
    if c {
        unenforced.push("cpu_limit_clamped_to_hard_rlimit");
    }
    let (fsize, c) = clamp(libc::RLIMIT_FSIZE, limits.fsize_bytes);
    if c {
        unenforced.push("file_size_limit_clamped_to_hard_rlimit");
    }
    let (nofile, _) = clamp(libc::RLIMIT_NOFILE, limits.nofile);
    let (nproc, nproc_clamped) = clamp(libc::RLIMIT_NPROC, limits.max_processes);
    if nproc_clamped {
        unenforced.push("process_limit_clamped_to_hard_rlimit");
    }
    // The fork-bomb guard is sized from the MEASURED ambient task count on
    // Linux. Elsewhere there is no cheap equivalent, so it falls back to a fixed
    // ceiling — a weaker guarantee, and one a caller should be told about rather
    // than left to infer from the platform.
    if current_uid_tasks().is_none() {
        unenforced.push("process_limit_is_a_fixed_ceiling_not_measured");
    }
    // RLIMIT_NPROC does not bind a process whose EFFECTIVE uid is 0: the kernel
    // exempts privileged processes. So as root the ceiling is computed, set,
    // and has no effect, while the result said nothing about it — which reads
    // as "the process ceiling was applied".
    //
    // Running as root is a deployment error and this behaviour is documented
    // kernel semantics, so it is not an escape. It is a reporting-fidelity
    // defect, and the Python fallback carries the same entry so the two
    // backends agree about what they could not apply. scripts/check_parity.py
    // gates that they both have one.
    // SAFETY: geteuid() cannot fail and touches no memory.
    if unsafe { libc::geteuid() } == 0 {
        unenforced.push("process_limit_not_enforced_for_uid_0");
    }

    // RLIMIT_AS on macOS: Darwin accepts the call but does not enforce address
    // space the way Linux does, and a large soft value can be rejected outright.
    // Setting it there buys an illusion, so it is skipped and reported instead —
    // `--max-memory-mb` is a Linux guarantee, not a portable one.
    let address_space = if cfg!(target_os = "macos") {
        unenforced.push("memory_limit_not_enforced_on_macos");
        None
    } else {
        let (v, c) = clamp(libc::RLIMIT_AS, limits.memory_bytes);
        if c {
            unenforced.push("memory_limit_clamped_to_hard_rlimit");
        }
        Some(v)
    };

    (
        Rlimits {
            cpu,
            address_space,
            fsize,
            nofile,
            nproc,
        },
        unenforced,
    )
}

/// Runs in the child between fork and exec. Must be async-signal-safe: no
/// allocation, no locks, no I/O. Every value here was computed in the parent.
fn apply(r: &Rlimits) {
    unsafe {
        let set = |res: RlimitResource, v: u64| {
            let rl = libc::rlimit {
                rlim_cur: v,
                rlim_max: v,
            };
            libc::setrlimit(res, &rl);
        };
        set(libc::RLIMIT_CPU, r.cpu);
        if let Some(as_bytes) = r.address_space {
            set(libc::RLIMIT_AS, as_bytes);
        }
        set(libc::RLIMIT_FSIZE, r.fsize);
        set(libc::RLIMIT_NOFILE, r.nofile);
        set(libc::RLIMIT_NPROC, r.nproc);
        set(libc::RLIMIT_CORE, 0);
    }
}

/// ru_maxrss is KiB on Linux and BYTES on macOS/BSD. Reading one as the other is
/// a silent 1024x error — and it does not merely report the wrong number: the MLE verdict
/// compares peak memory against the configured cap, so on macOS every signalled
/// exit looked like a memory kill.
fn maxrss_to_kb(ru_maxrss: i64) -> u64 {
    let v = ru_maxrss.max(0) as u64;
    if cfg!(any(target_os = "macos", target_os = "ios")) {
        v / 1024
    } else {
        v
    }
}

/// `no_net` via a seccomp-bpf syscall filter (Linux). The LD_PRELOAD shim
/// (`blocknet.so`) only interposes libc SYMBOLS, so a dynamically-linked
/// `ctypes`/`dlsym` call or a raw `syscall` bypasses it — verified live in the
/// 2026-08-21 audit (E-1). A seccomp filter refuses, in the kernel, every
/// syscall-level way unprivileged code can open an `AF_INET`/`AF_INET6` socket:
/// `socket()` by domain, `io_uring` (which can open/connect a socket inside the
/// kernel without a `socket()`/`connect()` syscall), the x32 ABI and foreign-arch
/// compat range (see `seccomp::filter`). A raw `syscall` cannot get around it the
/// way it walks around the symbol shim, while `AF_UNIX` and other domains (runtimes
/// use them for internal plumbing) are left alone.
///
/// Installed in `pre_exec` alongside the rlimits, before `execve`. It needs
/// `NO_NEW_PRIVS` (so an unprivileged process may install it) and survives the
/// exec, applying to the caller's program for its whole life.
#[cfg(target_os = "linux")]
mod seccomp {
    // AUDIT_ARCH_* live in <linux/audit.h>, not the libc crate: EM value |
    // __AUDIT_ARCH_64BIT (0x8000_0000) | __AUDIT_ARCH_LE (0x4000_0000).
    #[cfg(target_arch = "x86_64")]
    const NATIVE_AUDIT_ARCH: u32 = 0xC000_003E; // EM_X86_64 = 62
    #[cfg(target_arch = "aarch64")]
    const NATIVE_AUDIT_ARCH: u32 = 0xC000_00B7; // EM_AARCH64 = 183

    // seccomp_data offsets (seccomp(2)): nr @0, arch @4, args[0] @16. Both
    // supported arches are little-endian, so a socket domain (a small int)
    // sits in the low 32-bit word loaded at offset 16.
    const OFF_NR: u32 = 0;
    const OFF_ARCH: u32 = 4;
    const OFF_ARG0: u32 = 16;
    const SECCOMP_RET_DATA: u32 = 0x0000_ffff; // errno lives in the low 16 bits

    #[inline]
    fn stmt(code: u16, k: u32) -> libc::sock_filter {
        libc::sock_filter {
            code,
            jt: 0,
            jf: 0,
            k,
        }
    }
    #[inline]
    fn jeq(k: u32, jt: u8, jf: u8) -> libc::sock_filter {
        libc::sock_filter {
            code: (libc::BPF_JMP | libc::BPF_JEQ | libc::BPF_K) as u16,
            jt,
            jf,
            k,
        }
    }

    /// Close EVERY unprivileged path that creates an `AF_INET`/`AF_INET6` socket,
    /// not just the `socket()` syscall — a raw syscall can reach the network by
    /// other doors that a naive socket-only filter leaves open (found in review):
    ///   - `socket(AF_INET|AF_INET6, …)`            → EACCES
    ///   - `io_uring_setup`/`enter`/`register`       → ENOSYS. io_uring dispatches
    ///     `IORING_OP_SOCKET`/`IORING_OP_CONNECT` INSIDE the kernel, so seccomp
    ///     never sees a `socket`/`connect` syscall for them; refusing ring
    ///     creation is the only syscall-level way to stop it. ENOSYS (not EACCES)
    ///     so a runtime that merely probes io_uring falls back to epoll cleanly.
    ///   - the x32/compat syscall range (`nr >= 0x4000_0000`) → KILL. An x32
    ///     process carries `arch == AUDIT_ARCH_X86_64` yet issues `socket` as
    ///     `__X32_SYSCALL_BIT | 41`, which would miss the `SYS_socket` check
    ///     below; no valid native syscall on either supported arch is that high.
    ///   - a foreign `arch` (32-bit-compat `socketcall`) → KILL.
    ///
    /// Everything else — `AF_UNIX`, `AF_NETLINK` (NSS), `socketpair`, `connect`,
    /// and every non-`socket` syscall — is allowed.
    fn filter() -> Vec<libc::sock_filter> {
        let ld = (libc::BPF_LD | libc::BPF_W | libc::BPF_ABS) as u16;
        let ret = (libc::BPF_RET | libc::BPF_K) as u16;
        let jge = (libc::BPF_JMP | libc::BPF_JGE | libc::BPF_K) as u16;
        vec![
            stmt(ld, OFF_ARCH),            // 0: A = arch
            jeq(NATIVE_AUDIT_ARCH, 0, 13), // 1: arch != native      -> KILL (15)
            stmt(ld, OFF_NR),              // 2: A = nr
            libc::sock_filter {
                code: jge,
                jt: 11,
                jf: 0,
                k: 0x4000_0000,
            }, // 3: x32/compat bit -> KILL (15)
            jeq(libc::SYS_io_uring_setup as u32, 7, 0), // 4: io_uring_setup       -> ENOSYS (12)
            jeq(libc::SYS_io_uring_enter as u32, 6, 0), // 5: io_uring_enter       -> ENOSYS (12)
            jeq(libc::SYS_io_uring_register as u32, 5, 0), // 6: io_uring_register    -> ENOSYS (12)
            jeq(libc::SYS_socket as u32, 0, 6), // 7: not socket           -> ALLOW (14)
            stmt(ld, OFF_ARG0),            // 8: A = domain (args[0], low word)
            jeq(libc::AF_INET as u32, 3, 0), // 9: AF_INET              -> EACCES (13)
            jeq(libc::AF_INET6 as u32, 2, 0), // 10: AF_INET6            -> EACCES (13)
            stmt(ret, libc::SECCOMP_RET_ALLOW), // 11: other domain        -> allow
            stmt(
                ret,
                libc::SECCOMP_RET_ERRNO | (libc::ENOSYS as u32 & SECCOMP_RET_DATA),
            ), // 12: ENOSYS (io_uring)
            stmt(
                ret,
                libc::SECCOMP_RET_ERRNO | (libc::EACCES as u32 & SECCOMP_RET_DATA),
            ), // 13: EACCES (inet)
            stmt(ret, libc::SECCOMP_RET_ALLOW), // 14: ALLOW (non-socket)
            stmt(ret, libc::SECCOMP_RET_KILL_PROCESS), // 15: KILL (foreign arch / x32)
        ]
    }

    /// Is the kernel able to take a seccomp filter at all? `PR_GET_SECCOMP`
    /// returns the current mode (>= 0) when seccomp is compiled in, or fails
    /// with EINVAL when it is not. Probed in the PARENT, before fork, so the
    /// result decides both the child's path and the reported enforcement.
    ///
    /// This proves seccomp is CONFIGURED, not that a filter is INSTALLABLE:
    /// `CONFIG_SECCOMP=y` with `CONFIG_SECCOMP_FILTER=n`, or an inherited
    /// policy that denies `PR_SET_NO_NEW_PRIVS`, both pass this check while
    /// the real `PR_SET_SECCOMP` install would still fail. `spawn_and_wait`
    /// below is fine relying on this alone — it re-derives the real answer
    /// per run and fails the spawn if the install actually fails, so a false
    /// positive here costs it nothing but a wasted fork+exec attempt. A
    /// caller reporting the *capability* ahead of any run (`--capabilities`)
    /// cannot make that recovery, which is why it goes through
    /// `installable()` below instead of this function.
    pub fn available() -> bool {
        // PR_GET_SECCOMP == 21; not exported by the libc crate on every target.
        unsafe { libc::prctl(21) >= 0 }
    }

    /// Build the program in the parent (allocation is not async-signal-safe);
    /// the child only installs the already-built bytes.
    pub fn program() -> Vec<libc::sock_filter> {
        filter()
    }

    /// Installation canary: does the kernel actually let an unprivileged
    /// process install `prog`, right now? `available()` only proves seccomp is
    /// configured; this proves the filter is installable, by forking a
    /// disposable child that attempts the real install and exits 0/1 to
    /// report it. The child runs no payload — it installs and immediately
    /// exits — so this is safe to call outside of any sandboxed execution.
    ///
    /// Startup-only: called once per `--capabilities` invocation
    /// (`no_net_kernel_enforcement_available` below), never from the
    /// per-execution `spawn_and_wait` path, which already fails a real run
    /// closed on a genuine install failure and would pay for a second fork
    /// for no benefit.
    fn installable_with(prog: &[libc::sock_filter]) -> bool {
        if !available() {
            return false;
        }
        let pid = unsafe { libc::fork() };
        if pid < 0 {
            // Could not even fork a probe: report the weaker answer rather
            // than assume the filter would have installed.
            return false;
        }
        if pid == 0 {
            // Child: async-signal-safe from here on, same discipline as the
            // real pre_exec install below. Install the given program and
            // report the result via exit code — nothing else runs here.
            let rc = unsafe { install(prog) };
            unsafe { libc::_exit(if rc.is_ok() { 0 } else { 1 }) };
        }
        let mut status: libc::c_int = 0;
        loop {
            let r = unsafe { libc::waitpid(pid, &mut status, 0) };
            if r == pid {
                break;
            }
            if r == -1 {
                let e = std::io::Error::last_os_error();
                if e.raw_os_error() != Some(libc::EINTR) {
                    return false;
                }
            }
        }
        libc::WIFEXITED(status) && libc::WEXITSTATUS(status) == 0
    }

    /// The canary against the SAME program the real path installs — never a
    /// parallel filter that could drift from it.
    pub fn installable() -> bool {
        installable_with(&program())
    }

    /// Async-signal-safe: two `prctl` calls, no allocation. `prog` must outlive
    /// this call — it is built in the parent and copy-on-write inherited, so its
    /// pointer is valid in the child's address space. Returns Err if the kernel
    /// refuses the filter; the caller turns that into a failed spawn, so a
    /// requested `no_net` that cannot be enforced never runs (fail-closed).
    ///
    /// # Safety
    /// Runs between fork and execve in a child that must stay async-signal-safe.
    pub unsafe fn install(prog: &[libc::sock_filter]) -> std::io::Result<()> {
        let fprog = libc::sock_fprog {
            len: prog.len() as u16,
            filter: prog.as_ptr() as *mut libc::sock_filter,
        };
        // SAFETY: prctl is async-signal-safe; NO_NEW_PRIVS must precede an
        // unprivileged filter install; `fprog` points at `prog`, which the
        // caller guarantees outlives this call.
        let rc = unsafe {
            if libc::prctl(libc::PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0 {
                return Err(std::io::Error::last_os_error());
            }
            libc::prctl(
                libc::PR_SET_SECCOMP,
                libc::SECCOMP_MODE_FILTER as libc::c_ulong,
                &fprog as *const libc::sock_fprog as libc::c_ulong,
            )
        };
        if rc != 0 {
            return Err(std::io::Error::last_os_error());
        }
        Ok(())
    }

    #[cfg(test)]
    mod tests {
        use super::{installable, installable_with, program};

        // Positive control: this host is seccomp-capable Linux (the box
        // these tests run on), so the canary's success path is exercised
        // live — it actually installs the real no_net filter in a
        // throwaway child.
        #[test]
        fn the_real_program_installs_on_this_seccomp_capable_host() {
            assert!(installable());
        }

        // The failure path cannot be reached by disabling
        // CONFIG_SECCOMP_FILTER on this box, so it is exercised by handing
        // the canary a program the kernel is guaranteed to refuse: an empty
        // BPF program. `PR_SET_SECCOMP` requires at least one instruction,
        // so `install()` gets a real EINVAL from the kernel in the child —
        // this drives the exact "child's install failed" branch a
        // filter-less kernel would also take, through the same fork/wait/
        // exit-code plumbing `installable()` uses for the real program.
        #[test]
        fn an_uninstallable_program_reports_false() {
            assert!(!installable_with(&[]));
        }

        // installable_with must be reusing the real program's bytes, not a
        // parallel copy that could drift from what spawn_and_wait installs.
        #[test]
        fn installable_delegates_to_the_real_program() {
            assert_eq!(installable(), installable_with(&program()));
        }
    }
}

/// Whether this host can enforce `no_net` IN THE KERNEL, independent of any
/// particular run — the fact a capability-broker caller needs to decide
/// whether it may advertise network control truthfully. `true` only when a
/// seccomp filter is actually installable (Linux with `PR_GET_SECCOMP`
/// available); on a Linux kernel without seccomp the LD_PRELOAD symbol shim is
/// the (bypassable, best-effort) fallback and this reports `false` so a caller
/// does not mistake "some blocking happens" for "the kernel enforces it".
///
/// A per-run seccomp install can still independently fail after this reports
/// `true` (kernel state can change between probe and spawn), which is why
/// `spawn_and_wait` re-derives `no_net_seccomp_enforced` itself rather than
/// trusting this probe's answer into the run — this function exists for a
/// caller that needs the answer BEFORE any run exists to check, such as the
/// provider descriptor's `network_control` capability declaration.
///
/// Goes through `seccomp::installable()`, not the cheaper `available()`:
/// `available()` only proves `PR_GET_SECCOMP` reports a mode, which a kernel
/// with `CONFIG_SECCOMP=y`/`CONFIG_SECCOMP_FILTER=n` (or an inherited policy
/// that denies `PR_SET_NO_NEW_PRIVS`) would also pass while the real install
/// still fails. `installable()` runs an actual disposable-child install of
/// the real no_net program and reports what the kernel really did, which is
/// what a caller advertising `network_control` needs — this is startup-only
/// (once per `--capabilities` invocation), so the fork it costs is fine.
#[cfg(target_os = "linux")]
pub fn no_net_kernel_enforcement_available() -> bool {
    seccomp::installable()
}

/// macOS (and any other non-Linux Unix): no in-kernel `no_net` mechanism —
/// `no_net` there is only the best-effort DYLD symbol shim, never enforced by
/// the kernel. See the module-level table in `platform/mod.rs`.
#[cfg(not(target_os = "linux"))]
pub fn no_net_kernel_enforcement_available() -> bool {
    false
}

/// What the run loop sleeps on between two looks at the child.
///
/// It used to be a bare 10 ms sleep, so a program's end was noticed at the next
/// tick: 12.0 and 18.8 ms programs were both reported as 21 ms. This sleeps on
/// the exit itself — a pidfd on Linux, a kqueue on macOS. It only ever decides
/// WHEN the loop looks again. `waitid` still decides whether the child is gone
/// and the loop still owns the deadline and the kill, so a wake-up that comes
/// early, late or not at all cannot weaken either.
struct ExitWatch {
    /// None where the kernel has neither (Linux before 5.3, a container policy
    /// that refuses pidfd_open): the loop then ticks as it always did.
    fd: Option<OwnedFd>,
    tick: Duration,
}

impl ExitWatch {
    fn new(pid: libc::pid_t) -> Self {
        #[cfg(target_os = "linux")]
        let raw = unsafe { libc::syscall(libc::SYS_pidfd_open, pid, 0) } as libc::c_int;
        #[cfg(target_os = "macos")]
        let raw = {
            let _ = pid; // named in wait(), where the filter is registered
            unsafe { libc::kqueue() }
        };
        #[cfg(not(any(target_os = "linux", target_os = "macos")))]
        let raw = {
            let _ = pid;
            -1
        };
        ExitWatch {
            // SAFETY: a non-negative result is a descriptor nothing else owns.
            fd: (raw >= 0).then(|| unsafe { OwnedFd::from_raw_fd(raw) }),
            tick: Duration::from_millis(10),
        }
    }

    /// Return once the child has probably exited, and never later than `left`.
    fn wait(&mut self, pid: libc::pid_t, left: Duration) {
        let Some(fd) = &self.fd else {
            std::thread::sleep(self.tick.min(left));
            return;
        };
        match Self::block(fd.as_raw_fd(), pid, left) {
            0 => {} // `left` ran out; the loop checks the clock
            r if r < 0 && io::Error::last_os_error().raw_os_error() == Some(libc::EINTR) => {}
            // The exit was announced, or the watch is broken. Either way it has
            // nothing more to say, and asking again would return at once: that
            // is a busy loop whenever waitid is not ready yet, which macOS allows
            // for a moment and a traced child can stretch for as long as it
            // likes. So the descriptor goes and short ticks finish the job.
            _ => {
                self.fd = None;
                self.tick = Duration::from_millis(1);
            }
        }
    }

    /// poll/kevent's own return value: 0 on timeout, -1 on error, else ready.
    #[cfg(target_os = "macos")]
    fn block(fd: RawFd, pid: libc::pid_t, left: Duration) -> libc::c_int {
        let mut event: libc::kevent = unsafe { std::mem::zeroed() };
        event.ident = pid as libc::uintptr_t;
        event.filter = libc::EVFILT_PROC;
        event.flags = libc::EV_ADD | libc::EV_ONESHOT;
        event.fflags = libc::NOTE_EXIT;
        let mut out: libc::kevent = unsafe { std::mem::zeroed() };
        let timeout = libc::timespec {
            // Capped: kevent rejects a tv_sec it considers absurd.
            tv_sec: left.as_secs().min(86_400) as libc::time_t,
            tv_nsec: left.subsec_nanos() as libc::c_long,
        };
        // Registering a child that has already exited reports ESRCH as an event
        // in `out`, so that case returns 1 like any other exit.
        unsafe { libc::kevent(fd, &event, 1, &mut out, 1, &timeout) }
    }

    #[cfg(not(target_os = "macos"))]
    fn block(fd: RawFd, _pid: libc::pid_t, left: Duration) -> libc::c_int {
        let mut p = libc::pollfd {
            fd,
            events: libc::POLLIN,
            revents: 0,
        };
        // Rounded UP: rounding down would spin through the last millisecond.
        let ms = left.as_micros().div_ceil(1000).min(i32::MAX as u128) as libc::c_int;
        unsafe { libc::poll(&mut p, 1, ms) }
    }
}

pub fn spawn_and_wait(
    mut cmd: Command,
    limits: &ResolvedLimits,
    // Windows-only: the creation-time job path needs the raw
    // handles. Unix has no equivalent problem and ignores this.
    _stdio: super::RawStdio,
) -> io::Result<Wait> {
    let (rlimits, unenforced) = resolve(limits);
    // Own process group, so a timeout can killpg the child's whole tree.
    cmd.process_group(0);

    // no_net enforcement (Linux): build the seccomp program in the PARENT, since
    // the child (pre_exec) must be async-signal-safe and cannot allocate. Only
    // when the kernel supports seccomp; otherwise the LD_PRELOAD shim applied by
    // the caller is the (best-effort) fallback and this stays false.
    #[cfg(target_os = "linux")]
    let net_filter: Option<Vec<libc::sock_filter>> = if limits.no_net && seccomp::available() {
        Some(seccomp::program())
    } else {
        None
    };
    #[cfg(target_os = "linux")]
    let no_net_seccomp_enforced = net_filter.is_some();
    #[cfg(not(target_os = "linux"))]
    let no_net_seccomp_enforced = false;

    unsafe {
        cmd.pre_exec(move || {
            apply(&rlimits);
            // PR_SET_PDEATHSIG: the kernel SIGKILLs this child if its parent —
            // this executor — dies. Without it the child is orphaned whenever
            // the executor is killed rather than exiting on its own, and it
            // then has NO wall clock on it at all: verified by killing the
            // executor and watching `sleep` keep running.
            //
            // The parent cannot solve this from outside, because process_group(0)
            // above deliberately puts the child in a DIFFERENT group, so a
            // killpg aimed at the executor's group never reaches it. Asking the
            // kernel is the only reliable answer.
            //
            // Linux only; other unices have no equivalent, and the caller's
            // timeout remains the backstop there.
            #[cfg(target_os = "linux")]
            {
                libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGKILL);
                // Race: if the parent died between fork and here, we are already
                // orphaned and the signal will never come. Check and exit.
                if libc::getppid() == 1 {
                    libc::_exit(1);
                }
            }
            // The signal mask survives execve, so the child would otherwise
            // start life with SIGTERM blocked — it would ignore the very signal
            // used to stop it. sigprocmask is async-signal-safe and this side
            // of the fork is single-threaded.
            let mut empty: libc::sigset_t = std::mem::zeroed();
            libc::sigemptyset(&mut empty);
            libc::sigprocmask(libc::SIG_SETMASK, &empty, std::ptr::null_mut());
            // no_net: install the seccomp filter LAST — after our own setup
            // syscalls above, so none of them is ever subject to it — and
            // fail-closed: a requested no_net the kernel refuses to enforce
            // fails the spawn rather than running the caller's code unprotected.
            #[cfg(target_os = "linux")]
            if let Some(ref prog) = net_filter {
                seccomp::install(prog)?;
            }
            Ok(())
        });
    }
    install_termination_handler();
    let saved_mask = block_term_signals();
    let spawned = cmd.spawn();
    let child: Child = match spawned {
        Ok(c) => c,
        Err(e) => {
            restore_signal_mask(&saved_mask);
            return Err(e);
        }
    };
    // process_group(0) makes the child its own group leader, so pgid == pid.
    CHILD_PGID.store(child.id() as i32, Ordering::SeqCst);
    restore_signal_mask(&saved_mask);

    let start = Instant::now();
    let mut status: libc::c_int = 0;
    let mut rusage: libc::rusage = unsafe { std::mem::zeroed() };
    let mut timed_out = false;
    // What to report if the child cannot be reaped: SIGKILL is what it was sent,
    // unless it is seen to have ended by itself.
    let mut unreaped_status: libc::c_int = libc::SIGKILL;
    let pid = child.id() as libc::pid_t;
    let timeout = Duration::from_secs(limits.timeout_secs);
    let mut watch = ExitWatch::new(pid);

    // Looks without reaping: the pid, and with it the group's id, stays the
    // child's until everything below that uses it is done.
    loop {
        let mut info: libc::siginfo_t = unsafe { std::mem::zeroed() };
        let flags = libc::WEXITED | libc::WNOHANG | libc::WNOWAIT;
        if unsafe { libc::waitid(libc::P_PID, pid as libc::id_t, &mut info, flags) } != 0 {
            let e = io::Error::last_os_error();
            if e.raw_os_error() != Some(libc::EINTR) {
                kill_run(pid);
                // Cleared before the child is reaped: a stale pgid means a later
                // SIGTERM kills whatever process group has since taken that id.
                CHILD_PGID.store(0, Ordering::SeqCst);
                reap_within(pid, REAP_LIMIT, &mut status, &mut rusage);
                return Err(e);
            }
        } else if unsafe { info.si_pid() } == pid {
            unreaped_status = ended_status(&info);
            break;
        } else {
            let left = timeout.saturating_sub(start.elapsed());
            if left.is_zero() {
                timed_out = true;
                break;
            }
            watch.wait(pid, left);
        }
    }

    // On a timeout and (#207) on a NORMAL exit too: a payload that backgrounds
    // a child (e.g. `subprocess.Popen(['sleep', '1000'])`) and returns 0 leaves
    // a grandchild in this same process group, which would outlive the run with
    // no wall clock on it at all.
    kill_run(pid);
    CHILD_PGID.store(0, Ordering::SeqCst);
    if !reap_within(pid, REAP_LIMIT, &mut status, &mut rusage) {
        status = unreaped_status;
    }

    let (exit_code, signal) = if libc::WIFEXITED(status) {
        (libc::WEXITSTATUS(status) as i64, None)
    } else if libc::WIFSIGNALED(status) {
        (0, Some(libc::WTERMSIG(status)))
    } else {
        (status as i64, None)
    };

    // Each field is cast individually: time_t is i64 everywhere we care about,
    // but suseconds_t is i32 on macOS and i64 on Linux, so the mixed expression
    // does not even type-check on Darwin.
    let secs = rusage.ru_utime.tv_sec as i64 + rusage.ru_stime.tv_sec as i64;
    let usecs = rusage.ru_utime.tv_usec as i64 + rusage.ru_stime.tv_usec as i64;
    let cpu_ms = (secs * 1000 + usecs / 1000).max(0) as u64;

    Ok(Wait {
        exit_code,
        signal,
        timed_out,
        cpu_ms,
        peak_memory_kb: maxrss_to_kb(rusage.ru_maxrss as i64),
        no_net_seccomp_enforced,
        unenforced,
    })
}

/// Total tasks (threads) owned by this real uid, machine-wide — the number the
/// kernel compares RLIMIT_NPROC against. Linux only: /proc is where that lives,
/// and macOS has no equivalent that is cheap to read, so it returns None there
/// and the caller falls back to a fixed ceiling.
/// Measured once per process. The walk reads /proc/<pid>/status for every
/// process on the machine — 590 of them on the box this was measured on — and
/// it was being repeated: once eagerly at startup, then again inside `resolve`
/// for EVERY step, plus a third time by the `is_none()` check below which threw
/// the count away. A single C compile-and-run opened 1767 status files to
/// answer one question three times.
///
/// Once per invocation is also what main.rs already claimed in a comment. The
/// executor is short-lived and spawns one child tree, so a snapshot taken at
/// the first request is the same snapshot every later caller wanted.
static UID_TASKS: OnceLock<Option<u64>> = OnceLock::new();

pub fn current_uid_tasks() -> Option<u64> {
    *UID_TASKS.get_or_init(measure_uid_tasks)
}

fn measure_uid_tasks() -> Option<u64> {
    if !cfg!(target_os = "linux") {
        return None;
    }
    use std::io::Read;

    let uid = unsafe { libc::getuid() };
    let mut total: u64 = 0;
    let mut seen_any = false;
    // Reused across every process, so the walk allocates once rather than
    // ~600 times. Capacity, not a ceiling — see the read below.
    let mut buf: Vec<u8> = Vec::with_capacity(4096);

    for entry in std::fs::read_dir("/proc").ok()?.flatten() {
        let name = entry.file_name();
        let name = name.to_string_lossy();
        if name.is_empty() || !name.bytes().all(|b| b.is_ascii_digit()) {
            continue;
        }
        // read_to_end into a REUSED buffer, rather than read_to_string.
        //
        // /proc files report st_size == 0, so read_to_string cannot preallocate
        // and grows from scratch every time: measured at 7.65 reads per file,
        // 4631 reads for 597 processes. Reusing a Vec that already has capacity
        // keeps the syscall count down without allocating per process.
        //
        // NOT a single fixed-size read. A first version used one 4096-byte read
        // and was wrong twice over: `read` may legally return fewer bytes than
        // are available, and status can genuinely exceed 4 KiB — the kernel
        // emits the whole `Groups:` list before `Threads:`, and Linux allows up
        // to 65536 supplementary groups. On this machine `Threads:` sits at
        // byte 640 with 3456 bytes of headroom, so roughly 493 more groups
        // (routine on an LDAP/AD-joined host) would push it out of a 4 KiB
        // window. The process would then be counted as ONE task instead of its
        // real thread count, under-sizing RLIMIT_NPROC — and a truncated
        // `Threads:\t12345` can even parse as 123, which is worse than missing.
        let Ok(mut f) = std::fs::File::open(format!("/proc/{name}/status")) else {
            continue; // exited between readdir and open
        };
        buf.clear();
        if f.read_to_end(&mut buf).is_err() {
            continue; // exited mid-read
        }
        // Lossy, where read_to_string was strict: a task Name: may contain
        // bytes that are not valid UTF-8, and the old code skipped such a
        // process entirely rather than counting it. The replacement character
        // stays inside Name: and cannot disturb the ASCII fields parsed below.
        let status = String::from_utf8_lossy(&buf);

        let mut this_uid: Option<u32> = None;
        let mut threads: Option<u64> = None;
        for line in status.lines() {
            if let Some(rest) = line.strip_prefix("Uid:") {
                this_uid = rest.split_whitespace().next().and_then(|v| v.parse().ok());
            } else if let Some(rest) = line.strip_prefix("Threads:") {
                threads = rest.trim().parse().ok();
            }
            if this_uid.is_some() && threads.is_some() {
                break;
            }
        }
        if this_uid == Some(uid) {
            seen_any = true;
            total += threads.unwrap_or(1);
        }
    }
    if seen_any { Some(total) } else { None }
}

#[cfg(test)]
mod reap_tests {
    use super::*;

    #[test]
    #[allow(clippy::zombie_processes)] // reaped by reap_within, not by wait()
    fn reaping_stops_at_its_limit_and_works_once_the_child_is_killed() {
        let child = Command::new("sleep").arg("30").spawn().unwrap();
        let pid = child.id() as libc::pid_t;
        let mut status: libc::c_int = 0;
        let mut rusage: libc::rusage = unsafe { std::mem::zeroed() };
        let start = Instant::now();
        let limit = Duration::from_millis(50);
        assert!(!reap_within(pid, limit, &mut status, &mut rusage));
        assert!(start.elapsed() < Duration::from_secs(5));
        // It leads no group of its own here, so this reaches it by pid.
        kill_run(pid);
        assert!(reap_within(pid, REAP_LIMIT, &mut status, &mut rusage));
        assert!(libc::WIFSIGNALED(status) && libc::WTERMSIG(status) == libc::SIGKILL);
    }

    #[test]
    #[allow(clippy::zombie_processes)] // reaped by reap_within, not by wait()
    fn a_child_seen_but_not_reaped_has_the_status_a_reap_gives() {
        for script in ["exit 0", "exit 7", "kill -TERM $$"] {
            let child = Command::new("sh").args(["-c", script]).spawn().unwrap();
            let pid = child.id() as libc::pid_t;
            let mut info: libc::siginfo_t = unsafe { std::mem::zeroed() };
            let flags = libc::WEXITED | libc::WNOWAIT;
            let r = unsafe { libc::waitid(libc::P_PID, pid as libc::id_t, &mut info, flags) };
            assert_eq!(r, 0);
            let mut status: libc::c_int = 0;
            let mut rusage: libc::rusage = unsafe { std::mem::zeroed() };
            assert!(reap_within(pid, REAP_LIMIT, &mut status, &mut rusage));
            assert_eq!(ended_status(&info), status, "{script}");
        }
    }
}

#[cfg(test)]
mod wait_tests {
    use super::*;
    use std::process::Stdio;

    fn limits(timeout_secs: u64) -> ResolvedLimits {
        ResolvedLimits {
            timeout_secs,
            cpu_secs: timeout_secs + 5,
            memory_bytes: 1 << 41,
            fsize_bytes: 1 << 28,
            nofile: 256,
            max_processes: 1 << 20,
            no_net: false,
        }
    }

    fn sh(script: &str) -> Command {
        let mut cmd = Command::new("/bin/sh");
        cmd.args(["-c", script])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        cmd
    }

    /// Does THIS host refuse a pidfd (Linux before 5.3, a container policy)? The
    /// loop then ticks by design, so the tests of the exit watch have no subject.
    /// Asked of the kernel, not of `ExitWatch`, or a broken watch would skip the
    /// tests that exist to catch it.
    fn skip_without_exit_watch(test: &str) -> bool {
        #[cfg(target_os = "linux")]
        {
            let fd = unsafe { libc::syscall(libc::SYS_pidfd_open, libc::getpid(), 0) };
            if fd < 0 {
                let why = io::Error::last_os_error();
                eprintln!("SKIP {test}: pidfd_open refused ({why})");
                return true;
            }
            unsafe { libc::close(fd as libc::c_int) };
        }
        let _ = test;
        false
    }

    /// A tick shows as lateness that DEPENDS on the length: programs a quarter
    /// of a tick apart end at the same tick. Starting a process costs every
    /// length the same, so the spread leaves the speed of the runner out of it.
    /// The fastest run of each length counts, over ten rounds of ten at most:
    /// noise only adds time and more runs get past it, while a tick is in every
    /// run.
    ///
    /// Not on macOS, whose `sleep` is itself late by an amount that depends on
    /// the length. The loop is the same there, and the test of the watch below
    /// says without milliseconds that it waits for the exit.
    #[cfg(not(target_os = "macos"))]
    #[test]
    fn a_short_run_is_noticed_when_it_ends_not_at_the_next_tick() {
        if skip_without_exit_watch("a_short_run_is_noticed_when_it_ends") {
            return;
        }
        let lengths = [12_000u64, 14_500, 17_000, 19_500];
        let mut late = Vec::new();
        let mut fastest = [u64::MAX; 4];
        for _ in 0..10 {
            for _ in 0..10 {
                for (best, us) in fastest.iter_mut().zip(lengths) {
                    let cmd = sh(&format!("exec sleep 0.0{us}"));
                    let t = Instant::now();
                    let w = spawn_and_wait(cmd, &limits(10), Default::default()).unwrap();
                    *best = (*best).min(t.elapsed().as_micros() as u64);
                    assert_eq!((w.exit_code, w.signal, w.timed_out), (0, None, false));
                }
            }
            late = fastest.iter().zip(lengths).map(|(t, us)| t - us).collect();
            if late.iter().max().unwrap() - late.iter().min().unwrap() < 4_000 {
                return;
            }
        }
        panic!("microseconds late, by program length {lengths:?}: {late:?}");
    }

    /// Dead and not reaped, which is where an orphan stays in a container whose
    /// first process does not reap.
    fn is_zombie(pid: i32) -> bool {
        std::fs::read_to_string(format!("/proc/{pid}/stat"))
            .is_ok_and(|s| s.rsplit(')').next().is_some_and(|t| t.starts_with(" Z")))
    }

    /// The clock still ends the run on time and still takes the whole group.
    #[test]
    fn the_timeout_fires_on_time_and_takes_the_grandchild() {
        let pidfile = std::env::temp_dir().join(format!("codecalc-wait-{}", std::process::id()));
        let script = format!("sleep 30 & echo $! > '{}'; sleep 30", pidfile.display());
        let t = Instant::now();
        let w = spawn_and_wait(sh(&script), &limits(1), Default::default()).unwrap();
        let took = t.elapsed();
        assert!(w.timed_out);
        assert_eq!(w.signal, Some(libc::SIGKILL));
        assert!(took >= Duration::from_secs(1), "killed early: {took:?}");
        assert!(took < Duration::from_secs(3), "killed late: {took:?}");
        let grandchild: i32 = std::fs::read_to_string(&pidfile)
            .unwrap()
            .trim()
            .parse()
            .unwrap();
        let _ = std::fs::remove_file(&pidfile);
        assert!(grandchild > 1);
        // SIGKILL is sent, not awaited, and init reaps the orphan.
        let gone = (0..200).any(|_| {
            std::thread::sleep(Duration::from_millis(10));
            is_zombie(grandchild) || unsafe { libc::kill(grandchild, 0) == -1 }
        });
        assert!(gone, "grandchild {grandchild} outlived the timeout");
    }

    /// Without a pidfd or a kqueue the loop must still tick, and a watch that
    /// has announced the exit must not be asked again.
    #[test]
    fn a_watch_that_cannot_block_falls_back_to_ticking() {
        let mut none = ExitWatch {
            fd: None,
            tick: Duration::from_millis(10),
        };
        let t = Instant::now();
        none.wait(1, Duration::from_secs(30));
        let took = t.elapsed();
        assert!(took >= Duration::from_millis(10) && took < Duration::from_secs(5));

        if skip_without_exit_watch("an announced exit is not asked for again") {
            return;
        }
        // One wait lasts until the program ends: a tick would come back at once.
        let mut child = sh("exec sleep 0.4").spawn().unwrap();
        let pid = child.id() as libc::pid_t;
        let mut watch = ExitWatch::new(pid);
        assert!(watch.fd.is_some(), "this OS should offer an exit watch");
        let t = Instant::now();
        watch.wait(pid, Duration::from_secs(30));
        let took = t.elapsed();
        assert!(
            took > Duration::from_millis(200),
            "came back early: {took:?}"
        );
        assert!(
            took < Duration::from_secs(10),
            "slept past the exit: {took:?}"
        );
        assert!(watch.fd.is_none());
        child.wait().unwrap();
    }
}
