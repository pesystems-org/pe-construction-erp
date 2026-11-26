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
 * HOW it works: pure out-of-process patching. The child is spawned
 * NORMALLY - no debug flags - and this process then polls the process
 * tree: every descendant of the child is watched via Toolhelp snapshots,
 * and the moment shell32.dll appears in a descendant's module list its
 * ShellExecute* entry points are overwritten with `mov eax, 0x21; ret`
 * (a legal >32 success result) via WriteProcessMemory. Since the ad call
 * itself requires shell32 to be loaded, patching on the first poll that
 * sees the module always lands before any call site can run.
 *
 * Why NOT a debugger: the previous design launched the tree under
 * DEBUG_PROCESS and detached each descendant at its initial breakpoint.
 * Measured 2026-11-18 (DwgExporter 18.4.1, podlojka.dwg 16.3 MB): the
 * engine's loader breakpoint never arrived, so it stayed a debuggee for
 * its whole run - and ANY debuggee contact left the engine ~10x slower
 * even AFTER DebugActiveProcessStop, most likely a detected-debugger
 * degraded mode inside the binary. Unguarded: 100% in ~60 s. Debugged-
 * then-detached: 82% after 360 s. A debugger-based supervisor cannot be
 * fast on this binary family, so supervision moved to polling: the
 * converter is never suspended, never debugged, and runs at native speed.
 *
 * Residual risk accepted deliberately: a descendant that loads shell32
 * and calls ShellExecute within a single poll interval (~75 ms) could
 * slip one browser open before the patch lands. Far better than a
 * guaranteed 10x-throttled conversion.
 *
 * Nothing about any image on disk is touched, so signatures stay valid
 * and the technique survives upstream re-downloads.
 *
 * Usage: ddc_guard.exe <converter.exe> [args...]
 * The child's command line is the tail of this process's own command line,
 * so quoting survives verbatim; std handles and cwd are inherited, and the
 * direct child's exit code becomes ours.
 */
#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif
#include <windows.h>
#include <tlhelp32.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static const char *kShellApi[] = {
    "ShellExecuteW",
    "ShellExecuteA",
    "ShellExecuteExW",
    "ShellExecuteExA",
};

/* mov eax, 0x21 ; ret  ->  returns HINSTANCE(33), "success". */
static const unsigned char kStub[] = {0xB8, 0x21, 0x00, 0x00, 0xC3};

/* How often the tree is re-scanned. The ad call site needs shell32 mapped,
 * and the mapping is visible for the rest of the run once loaded, so a
 * ~75 ms cadence leaves an attacker-visible window of at most one poll. */
static const DWORD kPollMs = 75;

#define MAX_TRACKED 64
typedef struct {
    DWORD pid;
    int patched;      /* shell32 seen and stubs written */
    int dead;
} tracked;
static tracked g_tr[MAX_TRACKED];
static int g_tr_count;

static tracked *slot_for_pid(DWORD pid)
{
    for (int i = 0; i < g_tr_count; i++)
        if (g_tr[i].pid == pid)
            return &g_tr[i];
    return NULL;
}

/* Write the stub over ShellExecute* entry points inside the target's own
 * copy of shell32. Our shell32 and the child's are the same file on this
 * machine, so a function's offset from the module base is identical. */
static void neuter_shell_execute(HANDLE proc, LPVOID shell32_base)
{
    HMODULE local = GetModuleHandleW(L"shell32.dll");
    if (!local)
        local = LoadLibraryW(L"shell32.dll");
    if (!local || !proc || !shell32_base)
        return;
    for (size_t i = 0; i < sizeof(kShellApi) / sizeof(kShellApi[0]); i++) {
        FARPROC fp = GetProcAddress(local, kShellApi[i]);
        if (!fp)
            continue;
        LPVOID target = (LPBYTE)shell32_base + ((LPBYTE)fp - (LPBYTE)local);
        DWORD oldp;
        if (!VirtualProtectEx(proc, target, sizeof(kStub), PAGE_EXECUTE_READWRITE, &oldp))
            continue;
        SIZE_T written = 0;
        WriteProcessMemory(proc, target, kStub, sizeof(kStub), &written);
        DWORD tmp;
        VirtualProtectEx(proc, target, sizeof(kStub), oldp, &tmp);
        FlushInstructionCache(proc, target, sizeof(kStub));
    }
}

/* If shell32 is already mapped in pid, patch it (once) and mark the slot.
 * Opens the process with just the rights the patch needs. */
static void try_patch(tracked *t)
{
    if (t->patched || t->dead)
        return;
    HANDLE snap = CreateToolhelp32Snapshot(TH32CS_SNAPMODULE, t->pid);
    if (snap == INVALID_HANDLE_VALUE) {
        /* Process likely exited between the tree scan and now. */
        t->dead = 1;
        return;
    }
    MODULEENTRY32W me;
    me.dwSize = sizeof(me);
    LPVOID base = NULL;
    if (Module32FirstW(snap, &me)) {
        do {
            if (_wcsicmp(me.szModule, L"shell32.dll") == 0) {
                base = me.modBaseAddr;
                break;
            }
        } while (Module32NextW(snap, &me));
    }
    CloseHandle(snap);
    if (!base)
        return;
    HANDLE proc = OpenProcess(
        PROCESS_VM_OPERATION | PROCESS_VM_WRITE | PROCESS_QUERY_INFORMATION,
        FALSE, t->pid);
    if (!proc)
        return; /* try again next poll - process may still be setting up */
    neuter_shell_execute(proc, base);
    CloseHandle(proc);
    t->patched = 1;
    if (getenv("DDC_GUARD_TRACE"))
        fwprintf(stderr, L"[guard] patched pid=%lu\n", t->pid);
}

/* Register every live descendant of root_pid (and root itself) for
 * patching; returns the set of pids currently in the tree. */
static void scan_tree(DWORD root_pid)
{
    HANDLE snap = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
    if (snap == INVALID_HANDLE_VALUE)
        return;
    /* Collect parent->child edges, then walk from the root down. */
    PROCESSENTRY32W pe;
    pe.dwSize = sizeof(pe);
    DWORD pids[4096];
    DWORD parents[4096];
    int n = 0;
    if (Process32FirstW(snap, &pe)) {
        do {
            if (n < 4096) {
                pids[n] = pe.th32ProcessID;
                parents[n] = pe.th32ParentProcessID;
                n++;
            }
        } while (Process32NextW(snap, &pe));
    }
    CloseHandle(snap);

    /* BFS from root_pid through the parent links. */
    DWORD queue[MAX_TRACKED];
    int head = 0, tail = 0;
    queue[tail++] = root_pid;
    while (head < tail && tail < MAX_TRACKED) {
        DWORD cur = queue[head++];
        for (int i = 0; i < n; i++) {
            if (parents[i] == cur && tail < MAX_TRACKED) {
                DWORD child = pids[i];
                int seen = 0;
                for (int q = 0; q < tail; q++)
                    if (queue[q] == child) { seen = 1; break; }
                if (!seen)
                    queue[tail++] = child;
            }
        }
    }
    for (int q = 0; q < tail; q++) {
        if (!slot_for_pid(queue[q]) && g_tr_count < MAX_TRACKED) {
            g_tr[g_tr_count].pid = queue[q];
            g_tr[g_tr_count].patched = 0;
            g_tr[g_tr_count].dead = 0;
            g_tr_count++;
        }
    }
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

    BOOL ok = CreateProcessW(
        NULL, cmd, NULL, NULL,
        TRUE,              /* inherit handles - stdio passthrough */
        0,                 /* NO debug flags - the child must never be a
                            * debuggee: debugger contact alone measured a
                            * ~10x slowdown on this binary family. */
        NULL, NULL, &si, &pi);
    if (!ok) {
        DWORD err = GetLastError();
        fwprintf(stderr, L"ddc_guard: CreateProcess failed (%lu)\n", err);
        free(cmd);
        return (int)(err & 0xFF) ? (int)(err & 0xFF) : 2;
    }
    free(cmd);
    CloseHandle(pi.hThread);

    /* Poll the tree until the direct child exits. Descendants can appear
     * and exit at any time; each is patched once, the first poll that sees
     * its shell32 mapped. */
    for (;;) {
        scan_tree(pi.dwProcessId);
        for (int i = 0; i < g_tr_count; i++)
            try_patch(&g_tr[i]);
        if (WaitForSingleObject(pi.hProcess, kPollMs) == WAIT_OBJECT_0)
            break;
    }

    DWORD child_exit = 0;
    GetExitCodeProcess(pi.hProcess, &child_exit);
    CloseHandle(pi.hProcess);
    return (int)child_exit;
}
