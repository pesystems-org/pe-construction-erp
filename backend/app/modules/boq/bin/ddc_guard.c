/* ddc_guard - run a signed converter binary under a debug supervisor that
 * neutralises ShellExecute* calls inside it AND its descendants.
 *
 * Why this exists: the DDC Community *Exporter.exe engines are
 * Authenticode-signed and carry an embedded
 *   https://datadrivenconstruction.io/index.php/go-to-the-full-version/?utm_content=
 * literal which they open in the user's default browser via
 * SHELL32!ShellExecuteW mid-run. Byte-patching the signed image invalidates
 * the signature and Windows refuses to start the exe (0xC0000022), so the
 * ad call has to be neutralised at the process boundary, not on disk.
 *
 * The installed layout is two-tier: find_converter resolves the ~48 KB
 * top-level wrapper, which spawns the ~2 MB engine under datadrivenlibs/.
 * The ad lives in the engine - a grandchild - so DEBUG_ONLY_THIS_PROCESS
 * cannot reach it. DEBUG_PROCESS puts the whole descendant tree under this
 * supervisor; each reported process gets its ShellExecute* entry points in
 * its own copy of shell32.dll overwritten with `mov eax, 0x21; ret` (a
 * legal >32 success result) at its loader breakpoint, and is then detached
 * so it runs at native speed with no browser capability.
 *
 * Staying attached for the whole run is not an option: measured 2026-10-27,
 * a kept-attached DWG conversion went from 1.1 s to 147 s and died with
 * 0xC0000142 because every first-chance exception round-trips through the
 * debugger. Attach, patch, detach is the whole mechanism.
 *
 * Nothing about any image on disk is touched, so signatures stay valid and
 * the technique survives upstream re-downloads.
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
static const unsigned char kStub[] = {0xB8, 0x21, 0x00, 0x00, 0x00, 0xC3};

/* Per-debuggee state: our supervisor sees every descendant the child tree
 * spawns, each with its own ASLR base for shell32. */
#define MAX_DEBUGGEES 64
typedef struct {
    DWORD pid;
    HANDLE proc;
    LPVOID shell32_base;
    int detached;
} dbg_state;
static dbg_state g_dbg[MAX_DEBUGGEES];
static int g_dbg_count;

static dbg_state *slot_for(DWORD pid)
{
    for (int i = 0; i < g_dbg_count; i++)
        if (g_dbg[i].pid == pid)
            return &g_dbg[i];
    return NULL;
}

/* Is this the DLL load event for shell32.dll?  The event hands us a file
 * HANDLE, so we ask the kernel for its name instead of trusting pointers
 * into the child. */
static int is_shell32_load(const LOAD_DLL_DEBUG_INFO *info)
{
    if (!info->hFile)
        return 0;
    WCHAR buf[MAX_PATH * 2];
    DWORD n = GetFinalPathNameByHandleW(info->hFile, buf, (DWORD)(sizeof(buf) / sizeof(buf[0])), 0);
    if (!n || n >= sizeof(buf) / sizeof(buf[0]))
        return 0;
    WCHAR *base = buf;
    for (WCHAR *p = buf; *p; p++)
        if (*p == L'\\')
            base = p + 1;
    return _wcsicmp(base, L"shell32.dll") == 0;
}

static void neuter_shell_execute(DWORD pid)
{
    HMODULE local = GetModuleHandleW(L"shell32.dll");
    if (!local)
        local = LoadLibraryW(L"shell32.dll");
    if (!local)
        return;
    /* Our shell32 and the child's are the same file on this machine, so a
     * function's offset from the module base is identical in both. */
    dbg_state *s = slot_for(pid);
    if (!s || !s->shell32_base || !s->proc)
        return;
    for (size_t i = 0; i < sizeof(kShellApi) / sizeof(kShellApi[0]); i++) {
        FARPROC fp = GetProcAddress(local, kShellApi[i]);
        if (!fp)
            continue;
        LPVOID target = (LPBYTE)s->shell32_base + ((LPBYTE)fp - (LPBYTE)local);
        DWORD oldp;
        if (!VirtualProtectEx(s->proc, target, sizeof(kStub), PAGE_EXECUTE_READWRITE, &oldp))
            continue;
        SIZE_T written = 0;
        WriteProcessMemory(s->proc, target, kStub, sizeof(kStub), &written);
        DWORD tmp;
        VirtualProtectEx(s->proc, target, sizeof(kStub), oldp, &tmp);
        FlushInstructionCache(s->proc, target, sizeof(kStub));
    }
}

int wmain(int argc, wchar_t **argv)
{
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
        DEBUG_PROCESS,     /* the child AND every descendant is our debuggee */
        NULL, NULL, &si, &pi);
    if (!ok) {
        DWORD err = GetLastError();
        fwprintf(stderr, L"ddc_guard: CreateProcess failed (%lu)\n", err);
        free(cmd);
        return (int)(err & 0xFF) ? (int)(err & 0xFF) : 2;
    }
    free(cmd);

    DWORD child_pid = pi.dwProcessId;
    DWORD child_exit = 0;
    int live = 0;              /* debuggees still attached */
    int root_neutered = 0;     /* the direct child was patched at its bp */
    int root_detached = 0;
    ULONGLONG root_bp_tick = 0;

    /* Descendants are only auto-reported while their PARENT is still a
     * debuggee, so the direct child cannot detach the moment its own
     * breakpoint lands - it would miss spawning the engine a few
     * microseconds later. It stays attached until its first descendant
     * has been neutered (its spawning role is then done), or a grace
     * window expires for layouts where we launch the engine directly. */
    for (;;) {
        /* Every debuggee detached or exited - nothing left to supervise.
         * Checked at the top because detach-on-breakpoint skips the bottom
         * of the loop via continue, and with no attached debuggees left no
         * further debug event can ever arrive to wake WaitForDebugEvent. */
        if (g_dbg_count > 0 && live == 0)
            break;
        DEBUG_EVENT ev;
        DWORD wait = INFINITE;
        if (root_neutered && !root_detached)
            wait = 150;        /* grace timer is ticking */
        if (!WaitForDebugEvent(&ev, wait)) {
            if (root_neutered && !root_detached &&
                GetTickCount64() - root_bp_tick > 1500)
                root_detached = 1;
            continue;
        }
        DWORD cont = DBG_CONTINUE;
        DWORD pid = ev.dwProcessId;
        if (getenv("DDC_GUARD_TRACE"))
            fwprintf(stderr, L"[guard] ev=%lu pid=%lu tid=%lu live=%d\n", ev.dwDebugEventCode, pid, ev.dwThreadId, live);
        switch (ev.dwDebugEventCode) {
        case CREATE_PROCESS_DEBUG_EVENT: {
            if (g_dbg_count < MAX_DEBUGGEES) {
                g_dbg[g_dbg_count].pid = pid;
                g_dbg[g_dbg_count].proc = ev.u.CreateProcessInfo.hProcess;
                g_dbg[g_dbg_count].shell32_base = NULL;
                g_dbg[g_dbg_count].detached = 0;
                g_dbg_count++;
                live++;
            }
            if (ev.u.CreateProcessInfo.hFile)
                CloseHandle(ev.u.CreateProcessInfo.hFile);
            if (ev.u.CreateProcessInfo.hThread)
                CloseHandle(ev.u.CreateProcessInfo.hThread);
            if (pid == child_pid && ev.u.CreateProcessInfo.hProcess &&
                ev.u.CreateProcessInfo.hProcess != pi.hProcess)
                CloseHandle(ev.u.CreateProcessInfo.hProcess);
            break;
        }
        case LOAD_DLL_DEBUG_EVENT: {
            dbg_state *s = slot_for(pid);
            if (s && !s->shell32_base && is_shell32_load(&ev.u.LoadDll))
                s->shell32_base = ev.u.LoadDll.lpBaseOfDll;
            if (ev.u.LoadDll.hFile)
                CloseHandle(ev.u.LoadDll.hFile);
            break;
        }
        case EXCEPTION_DEBUG_EVENT:
            if (ev.u.Exception.ExceptionRecord.ExceptionCode == EXCEPTION_BREAKPOINT) {
                dbg_state *s = slot_for(pid);
                if (s && !s->detached) {
                    /* Loader's initial breakpoint: all static imports are
                     * bound - patch shell32 entry points in this process. */
                    neuter_shell_execute(pid);
                    ContinueDebugEvent(pid, ev.dwThreadId, DBG_CONTINUE);
                    if (pid == child_pid) {
                        root_neutered = 1;
                        root_bp_tick = GetTickCount64();
                        /* Stay attached so descendants are still reported;
                         * detach happens when the first one is neutered. */
                    } else {
                        DebugActiveProcessStop(pid);
                        s->detached = 1;
                        live--;
                        if (s->proc) { CloseHandle(s->proc); s->proc = NULL; }
                        /* Root's spawning role is done - release it too. */
                        if (!root_detached) {
                            dbg_state *root = slot_for(child_pid);
                            if (root && !root->detached) {
                                DebugActiveProcessStop(child_pid);
                                root->detached = 1;
                                live--;
                                if (root->proc) { CloseHandle(root->proc); root->proc = NULL; }
                            }
                            root_detached = 1;
                        }
                    }
                    continue;
                }
            }
            /* Debug-print exceptions (0x40010006 / 0x4001000A) and real
             * faults must reach the debuggee - NOT_HANDLED passes them on. */
            cont = DBG_EXCEPTION_NOT_HANDLED;
            break;
        case EXIT_PROCESS_DEBUG_EVENT: {
            dbg_state *s = slot_for(pid);
            if (s && !s->detached) {
                if (pid == child_pid)
                    child_exit = ev.u.ExitProcess.dwExitCode;
                live--;
                s->detached = 1;
                if (s->proc) { CloseHandle(s->proc); s->proc = NULL; }
            }
            break;
        }
        case CREATE_THREAD_DEBUG_EVENT:
            if (ev.u.CreateThread.hThread)
                CloseHandle(ev.u.CreateThread.hThread);
            break;
        default:
            break;
        }
        ContinueDebugEvent(pid, ev.dwThreadId, cont);
    }

    /* If the root detached before exiting, its real exit code lives on
     * pi.hProcess - wait for it to actually finish first. */
    WaitForSingleObject(pi.hProcess, INFINITE);
    GetExitCodeProcess(pi.hProcess, &child_exit);
    CloseHandle(pi.hProcess);
    CloseHandle(pi.hThread);
    return (int)child_exit;
}
