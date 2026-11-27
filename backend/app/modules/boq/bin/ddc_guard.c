/* ddc_guard - run a signed converter binary while neutralising
 * ShellExecute* calls inside it AND its descendants.
 *
 * Why this exists: the DDC Community *Exporter.exe engines are
 * Authenticode-signed and carry an embedded
 *   https://datadrivenconstruction.io/index.php/go-to-the-full-version/?utm_content=
 * literal which they open in the user's default browser via
 * SHELL32!ShellExecuteW mid-run. Byte-patching the signed image invalidates
 * the signature and Windows refuses to start the exe (0xC0000022), so the
 * ad call has to be neutralised at the process boundary, not on disk.
 *
 * The shape that matters (measured 2026-11-27 on IfcExporter 18.x):
 *   ddc_guard -> IfcExporter.exe (Qt wrapper) -> datadrivenlibs\IfcExporter.exe
 *             -> datadrivenlibs\ddcifc.exe
 * ddcifc.exe is a tiny helper whose import table is little more than
 * shell32: it is started by a GRANDCHILD and reaches ShellExecute within
 * milliseconds of being created.
 *
 * HOW it works - three layers, none of them a debugger:
 *
 * 1. Discovery without polling. The child is created SUSPENDED, put in a
 *    Job Object that reports to an I/O completion port, then resumed. Every
 *    descendant joins the job automatically and the kernel posts
 *    JOB_OBJECT_MSG_NEW_PROCESS the moment it is created, before it has run
 *    any of its own code.
 * 2. Patch at the mapping, not at a poll. System DLLs sit at the same base
 *    in every process of a boot session, so "is shell32 mapped yet" is one
 *    VirtualQueryEx at OUR shell32 base (confirmed to be the same file). A
 *    new process is checked continuously until patched (at most kSpinMs),
 *    then every millisecond for kFastMs, and the ShellExecute* entry points are
 *    overwritten with `mov eax, 0x21; ret` (a legal >32 success result) the
 *    moment the image appears - long before the loader has finished the
 *    module's own dependencies, let alone reached a call site.
 * 3. Backstop. A process created in the tree whose image lies OUTSIDE the
 *    converter's folder and whose command line names the vendor's site is
 *    the ad launcher (a browser); it is terminated at birth. This holds
 *    even if a patch were ever late.
 *
 * History, so the same two mistakes are not made a third time:
 *  - 2026-10-27: first version supervised the tree as a debugger. Correct
 *    stub, but DwgExporter 18.4.1 ran ~10x slower as a debuggee even after
 *    detach (podlojka.dwg: 82% after 360 s vs 100% in ~60 s unguarded).
 *  - 2026-11-18: rewritten as a 75 ms poller. Two defects, measured
 *    2026-11-27 with a marker-file probe (no browser involved):
 *      a) the stub lost a byte (B8 21 00 00 C3 - `mov eax, 0xC3000021`, no
 *         ret), so a "neutralised" call ran on into the middle of the
 *         original function and killed its caller (0x80000003; WerFault on
 *         every converter run, "Error: converter crashed");
 *      b) a helper that calls at once beat the poll every time: 30 of 30
 *         opens got through, as a child and as a grandchild.
 *    Five launch sites also never used the guard at all.
 *
 * Nothing about any image on disk is touched, so signatures stay valid
 * and the technique survives upstream re-downloads.
 *
 * Diagnostics: DDC_GUARD_TRACE=1 prints what was seen and patched to
 * stderr. DDC_GUARD_NO_PATCH=1 disables layer 2 so layer 3 can be measured
 * on its own (tests only).
 *
 * Usage: ddc_guard.exe <converter.exe> [args...]
 * The child's command line is the tail of this process's own command line,
 * so quoting survives verbatim; std handles and cwd are inherited, and the
 * direct child's exit code becomes ours.
 *
 * Build (mingw64): gcc -O2 -municode -static -o ddc_guard.exe ddc_guard.c -lpsapi -lwinmm
 */
#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif
#include <windows.h>
#include <winternl.h>
#include <psapi.h>
#include <tlhelp32.h>
#include <mmsystem.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static const char *kShellApi[] = {
    "ShellExecuteW",
    "ShellExecuteA",
    "ShellExecuteExW",
    "ShellExecuteExA",
};

/* mov eax, 0x21 ; ret  ->  returns HINSTANCE(33), "success".
 * B8 takes a FOUR-byte immediate: six bytes in all. */
static const unsigned char kStub[] = {0xB8, 0x21, 0x00, 0x00, 0x00, 0xC3};
typedef char stub_must_be_six_bytes[(sizeof(kStub) == 6) ? 1 : -1];

/* The ad launcher's command line names this host. */
static const wchar_t kVendorHost[] = L"datadrivenconstruction.io";

static const double kSpinMs = 250.0;   /* checked continuously this long   */
static const double kFastMs = 3000.0;  /* then every ~1 ms this long       */
static const DWORD kSlowPollMs = 75;   /* then at this cadence             */
static const double kEnumEveryMs = 25.0; /* slow-path module walk cadence  */

#define MAX_TRACKED 256
typedef struct {
    DWORD pid;
    HANDLE h;
    int root;
    int patched;      /* shell32 seen and stubs written (or not patchable) */
    int dead;
    int vetted;       /* backstop decision made */
    LONGLONG born;    /* QPC ticks when first seen */
    LONGLONG last_enum;
} tracked;
static tracked g_tr[MAX_TRACKED];
static int g_tr_count;

static int g_trace;
static int g_no_patch;
static LONGLONG g_qpf;
static HMODULE g_shell32;                 /* OUR shell32 */
static WCHAR g_shell32_dev[1024];         /* its device path */
static WCHAR g_root_dir[1024];            /* converter folder, trailing '\' */
static size_t g_root_dir_len;

typedef LONG(WINAPI *NtQueryInformationProcess_t)(HANDLE, ULONG, PVOID, ULONG, PULONG);
static NtQueryInformationProcess_t g_ntqip;

static LONGLONG now_ticks(void)
{
    LARGE_INTEGER n;
    QueryPerformanceCounter(&n);
    return n.QuadPart;
}

static double ms_since(LONGLONG t0)
{
    return (double)(now_ticks() - t0) * 1000.0 / (double)g_qpf;
}

static tracked *slot_for_pid(DWORD pid)
{
    for (int i = 0; i < g_tr_count; i++)
        if (g_tr[i].pid == pid)
            return &g_tr[i];
    return NULL;
}

static const wchar_t *wcsistr(const wchar_t *hay, const wchar_t *needle)
{
    size_t n = wcslen(needle);
    for (; *hay; hay++)
        if (_wcsnicmp(hay, needle, n) == 0)
            return hay;
    return NULL;
}

/* Is the image mapped at `base` in `proc` the very file our shell32 is? */
static int is_our_shell32(HANDLE proc, LPVOID base)
{
    WCHAR name[1024];
    DWORD n = GetMappedFileNameW(proc, base, name, 1024);
    return n && n < 1024 && g_shell32_dev[0] && _wcsicmp(name, g_shell32_dev) == 0;
}

/* Write the stub over ShellExecute* entry points inside the target's own
 * copy of shell32. Same file as ours (checked by the caller), so a
 * function's offset from the module base is identical. Returns how many
 * entry points were written. */
static int neuter_shell_execute(HANDLE proc, LPVOID shell32_base)
{
    int done = 0;
    if (!g_shell32 || !proc || !shell32_base)
        return 0;
    for (size_t i = 0; i < sizeof(kShellApi) / sizeof(kShellApi[0]); i++) {
        FARPROC fp = GetProcAddress(g_shell32, kShellApi[i]);
        if (!fp)
            continue;
        LPVOID target = (LPBYTE)shell32_base + ((LPBYTE)fp - (LPBYTE)g_shell32);
        DWORD oldp;
        if (!VirtualProtectEx(proc, target, sizeof(kStub), PAGE_EXECUTE_READWRITE, &oldp))
            continue;
        SIZE_T written = 0;
        if (WriteProcessMemory(proc, target, kStub, sizeof(kStub), &written) && written == sizeof(kStub))
            done++;
        DWORD tmp;
        VirtualProtectEx(proc, target, sizeof(kStub), oldp, &tmp);
        FlushInstructionCache(proc, target, sizeof(kStub));
    }
    return done;
}

/* Where is shell32 in this process, if it is mapped yet? */
static LPVOID find_shell32(tracked *t)
{
    /* Fast path: one query at the address shell32 has in every process of
     * this boot session. True from the instant the image is mapped. */
    MEMORY_BASIC_INFORMATION mbi;
    if (g_shell32 && VirtualQueryEx(t->h, (LPCVOID)g_shell32, &mbi, sizeof(mbi)) == sizeof(mbi) &&
        mbi.Type == MEM_IMAGE && mbi.AllocationBase == (PVOID)g_shell32 &&
        is_our_shell32(t->h, (LPVOID)g_shell32))
        return (LPVOID)g_shell32;

    /* Slow path, throttled: shell32 relocated to another base (rare). Not
     * during the spin phase - a module walk costs a millisecond or two, and
     * the first milliseconds are exactly when the fast check must not wait. */
    if (ms_since(t->born) < kSpinMs)
        return NULL;
    if (t->last_enum && ms_since(t->last_enum) < kEnumEveryMs)
        return NULL;
    t->last_enum = now_ticks();
    HMODULE mods[1024];
    DWORD need = 0;
    if (!EnumProcessModulesEx(t->h, mods, sizeof(mods), &need, LIST_MODULES_64BIT))
        return NULL; /* loader not ready yet - not an error, look again */
    DWORD n = need / sizeof(HMODULE);
    if (n > 1024)
        n = 1024;
    for (DWORD i = 0; i < n; i++) {
        WCHAR base_name[64];
        if (GetModuleBaseNameW(t->h, mods[i], base_name, 64) && _wcsicmp(base_name, L"shell32.dll") == 0)
            return is_our_shell32(t->h, (LPVOID)mods[i]) ? (LPVOID)mods[i] : NULL;
    }
    return NULL;
}

static void try_patch(tracked *t)
{
    if (t->patched || t->dead || g_no_patch)
        return;
    /* A process is dead when it has exited - never because one look at it
     * failed (a process that is still starting cannot be listed yet). */
    if (WaitForSingleObject(t->h, 0) == WAIT_OBJECT_0) {
        t->dead = 1;
        return;
    }
    LPVOID base = find_shell32(t);
    if (!base)
        return;
    int n = neuter_shell_execute(t->h, base);
    t->patched = 1;
    if (g_trace)
        fwprintf(stderr, L"[guard] patched pid=%lu entries=%d after=%.1fms\n", t->pid, n, ms_since(t->born));
}

/* Layer 3: a foreign process in the tree that names the vendor's site is the
 * ad launcher. Family (anything under the converter folder) is never touched. */
static void vet(tracked *t)
{
    if (t->vetted || t->dead)
        return;
    if (t->root || !g_root_dir_len) {
        t->vetted = 1;
        return;
    }
    WCHAR image[1024];
    DWORD len = 1024;
    if (!QueryFullProcessImageNameW(t->h, 0, image, &len)) {
        if (ms_since(t->born) > kFastMs)
            t->vetted = 1; /* could not tell; leave it alone */
        return;
    }
    if (_wcsnicmp(image, g_root_dir, g_root_dir_len) == 0) {
        t->vetted = 1;
        if (g_trace)
            fwprintf(stderr, L"[guard] new pid=%lu family %ls\n", t->pid, image + g_root_dir_len);
        return;
    }
    static BYTE buf[70000];
    ULONG ret = 0;
    if (!g_ntqip || g_ntqip(t->h, 60 /* ProcessCommandLineInformation */, buf, sizeof(buf) - 2, &ret) != 0) {
        if (ms_since(t->born) > kFastMs)
            t->vetted = 1;
        return;
    }
    UNICODE_STRING *us = (UNICODE_STRING *)buf;
    t->vetted = 1;
    if (!us->Buffer)
        return;
    us->Buffer[us->Length / sizeof(WCHAR)] = L'\0';
    if (wcsistr(us->Buffer, kVendorHost)) {
        TerminateProcess(t->h, 0);
        t->dead = 1;
        if (g_trace)
            fwprintf(stderr, L"[guard] blocked launch pid=%lu %ls\n", t->pid, image);
    } else if (g_trace) {
        fwprintf(stderr, L"[guard] new pid=%lu foreign %ls\n", t->pid, image);
    }
}

static void track(DWORD pid, int root)
{
    if (!pid || slot_for_pid(pid) || g_tr_count >= MAX_TRACKED)
        return;
    tracked *t = &g_tr[g_tr_count++];
    memset(t, 0, sizeof(*t));
    t->pid = pid;
    t->root = root;
    t->born = now_ticks();
    t->h = OpenProcess(
        PROCESS_VM_OPERATION | PROCESS_VM_WRITE | PROCESS_VM_READ | PROCESS_QUERY_INFORMATION |
            PROCESS_TERMINATE | SYNCHRONIZE,
        FALSE, pid);
    if (!t->h)
        t->dead = 1; /* already gone, or not ours to touch */
}

/* Safety net: walk the process list for descendants the job did not report
 * (job assignment refused, or a pre-Windows-8 nested-job limitation). */
static void scan_tree(DWORD root_pid)
{
    HANDLE snap = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
    if (snap == INVALID_HANDLE_VALUE)
        return;
    static DWORD pids[8192];
    static DWORD parents[8192];
    int n = 0;
    PROCESSENTRY32W pe;
    pe.dwSize = sizeof(pe);
    if (Process32FirstW(snap, &pe)) {
        do {
            if (n < 8192) {
                pids[n] = pe.th32ProcessID;
                parents[n] = pe.th32ParentProcessID;
                n++;
            }
        } while (Process32NextW(snap, &pe));
    }
    CloseHandle(snap);

    DWORD queue[MAX_TRACKED];
    int head = 0, tail = 0;
    queue[tail++] = root_pid;
    while (head < tail && tail < MAX_TRACKED) {
        DWORD cur = queue[head++];
        for (int i = 0; i < n; i++) {
            if (parents[i] == cur && tail < MAX_TRACKED) {
                int seen = 0;
                for (int q = 0; q < tail; q++)
                    if (queue[q] == pids[i]) { seen = 1; break; }
                if (!seen)
                    queue[tail++] = pids[i];
            }
        }
    }
    for (int q = 1; q < tail; q++)
        track(queue[q], 0);
}

int wmain(int argc, wchar_t **argv)
{
    /* Trace lines must land in the pipe immediately - redirected stderr is
     * block-buffered by default. */
    setvbuf(stderr, NULL, _IONBF, 0);
    if (argc < 2) {
        fwprintf(stderr, L"ddc_guard: usage: ddc_guard.exe <program> [args...]\n");
        return 2;
    }
    g_trace = getenv("DDC_GUARD_TRACE") != NULL;
    g_no_patch = getenv("DDC_GUARD_NO_PATCH") != NULL;

    LARGE_INTEGER qpf;
    QueryPerformanceFrequency(&qpf);
    g_qpf = qpf.QuadPart ? qpf.QuadPart : 1;

    g_shell32 = LoadLibraryW(L"shell32.dll");
    if (g_shell32) {
        DWORD n = GetMappedFileNameW(GetCurrentProcess(), (LPVOID)g_shell32, g_shell32_dev, 1024);
        if (!n || n >= 1024)
            g_shell32_dev[0] = L'\0';
    }
    HMODULE ntdll = GetModuleHandleW(L"ntdll.dll");
    if (ntdll)
        g_ntqip = (NtQueryInformationProcess_t)(void *)GetProcAddress(ntdll, "NtQueryInformationProcess");

    /* Rebuild the child command line from the tail of our own command line. */
    LPWSTR full = GetCommandLineW();
    LPWSTR p = full;
    if (*p == L'"') {
        p++;
        while (*p && *p != L'"') p++;
        if (*p == L'"') p++;
    } else {
        while (*p && *p != L' ' && *p != L'\t') p++;
    }
    while (*p == L' ' || *p == L'\t') p++;
    if (!*p) {
        fwprintf(stderr, L"ddc_guard: no child command line\n");
        return 2;
    }

    STARTUPINFOW si;
    memset(&si, 0, sizeof(si));
    si.cb = sizeof(si);
    si.dwFlags = STARTF_USESTDHANDLES;
    si.hStdInput = GetStdHandle(STD_INPUT_HANDLE);
    si.hStdOutput = GetStdHandle(STD_OUTPUT_HANDLE);
    si.hStdError = GetStdHandle(STD_ERROR_HANDLE);

    PROCESS_INFORMATION pi;
    memset(&pi, 0, sizeof(pi));

    size_t len = wcslen(p) + 1;
    LPWSTR cmd = (LPWSTR)malloc(len * sizeof(WCHAR));
    if (!cmd)
        return 2;
    memcpy(cmd, p, len * sizeof(WCHAR));

    /* The job and its port exist BEFORE the child runs, so no descendant
     * can be created unseen. */
    HANDLE job = CreateJobObjectW(NULL, NULL);
    HANDLE port = job ? CreateIoCompletionPort(INVALID_HANDLE_VALUE, NULL, 0, 1) : NULL;
    if (job && port) {
        JOBOBJECT_ASSOCIATE_COMPLETION_PORT acp;
        acp.CompletionKey = (PVOID)1;
        acp.CompletionPort = port;
        if (!SetInformationJobObject(job, JobObjectAssociateCompletionPortInformation, &acp, sizeof(acp))) {
            CloseHandle(port);
            port = NULL;
        }
    }

    BOOL ok = CreateProcessW(
        NULL, cmd, NULL, NULL,
        TRUE,              /* inherit handles - stdio passthrough */
        CREATE_SUSPENDED,  /* NO debug flags - the child must never be a
                            * debuggee: debugger contact alone measured a
                            * ~10x slowdown on this binary family. Suspended
                            * only until it is in the job. */
        NULL, NULL, &si, &pi);
    if (!ok) {
        DWORD err = GetLastError();
        fwprintf(stderr, L"ddc_guard: CreateProcess failed (%lu)\n", err);
        free(cmd);
        return (int)(err & 0xFF) ? (int)(err & 0xFF) : 2;
    }
    free(cmd);

    if (port && !AssignProcessToJobObject(job, pi.hProcess)) {
        if (g_trace)
            fwprintf(stderr, L"[guard] job refused (%lu) - falling back to tree scans\n", GetLastError());
        CloseHandle(port);
        port = NULL;
    }

    /* The converter folder: everything under it is family. */
    DWORD rlen = 1024;
    if (QueryFullProcessImageNameW(pi.hProcess, 0, g_root_dir, &rlen)) {
        WCHAR *slash = wcsrchr(g_root_dir, L'\\');
        if (slash) {
            slash[1] = L'\0';
            g_root_dir_len = wcslen(g_root_dir);
        }
    }

    track(pi.dwProcessId, 1);
    timeBeginPeriod(1);
    SetThreadPriority(GetCurrentThread(), THREAD_PRIORITY_HIGHEST);
    ResumeThread(pi.hThread);
    CloseHandle(pi.hThread);

    /* A process-list snapshot takes ~10 ms on a busy machine (measured) -
     * long enough for a small helper to load shell32 and call. With a job
     * every descendant is announced, so the list is never walked; without
     * one it is the only way to find them. */
    LONGLONG last_scan = now_ticks();
    for (;;) {
        /* How hot is the tree: 2 = a process is in its first kSpinMs and
         * still unpatched, 1 = within kFastMs, 0 = settled. */
        int heat = 0;
        if (!g_no_patch) {
            for (int i = 0; i < g_tr_count; i++) {
                if (g_tr[i].dead || g_tr[i].patched)
                    continue;
                double age = ms_since(g_tr[i].born);
                if (age < kSpinMs) { heat = 2; break; }
                if (age < kFastMs) heat = 1;
            }
        }
        DWORD timeout = heat == 2 ? 0 : (heat == 1 ? 1 : kSlowPollMs);

        if (port) {
            DWORD msg;
            ULONG_PTR key;
            LPOVERLAPPED ov;
            BOOL got = GetQueuedCompletionStatus(port, &msg, &key, &ov, timeout);
            while (got) {
                if (msg == JOB_OBJECT_MSG_NEW_PROCESS)
                    track((DWORD)(ULONG_PTR)ov, 0);
                got = GetQueuedCompletionStatus(port, &msg, &key, &ov, 0);
            }
        } else if (timeout) {
            WaitForSingleObject(pi.hProcess, timeout);
        }

        if (!port && ms_since(last_scan) >= 5.0) {
            scan_tree(pi.dwProcessId);
            last_scan = now_ticks();
        }
        for (int i = 0; i < g_tr_count; i++) {
            vet(&g_tr[i]);
            try_patch(&g_tr[i]);
        }
        if (WaitForSingleObject(pi.hProcess, 0) == WAIT_OBJECT_0)
            break;
        /* Yield, do not spin flat out. Measured 2026-11-27 with a helper that
         * calls as its first action: yielding let 1 open in 30 through; a
         * pure spin let 20 in 100 through on an idle machine - a watcher that
         * never yields at raised priority starves a child placed on its own
         * core, which then starts late and races the slower cadence. */
        if (heat == 2)
            SwitchToThread();
    }
    timeEndPeriod(1);

    DWORD child_exit = 0;
    GetExitCodeProcess(pi.hProcess, &child_exit);
    CloseHandle(pi.hProcess);
    for (int i = 0; i < g_tr_count; i++)
        if (g_tr[i].h)
            CloseHandle(g_tr[i].h);
    if (port)
        CloseHandle(port);
    if (job)
        CloseHandle(job); /* no kill-on-close: descendants are left alone */
    return (int)child_exit;
}
